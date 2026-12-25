"""A person's month through GET /v1/me/usage/month (R9-094).

The rows are booked by the real ledger functions on Postgres, as the owner's own role. The
month start, the groups and the sums are covered case by case, on the community engine, in
``tests/unit/services/test_background_limit.py``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from persona.credits import capture_up_to_idempotent
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.jobs.queue import HELD_PRIORITY, JobQueue
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_UID = "user_month_b3"
_OTHER = "user_month_b3_other"


@pytest.fixture
def ctx(
    migrated_engine: Engine,  # noqa: ARG001 - session schema + grants
) -> Iterator[tuple[TestClient, Engine, Engine]]:
    """The app, an engine with the app's own role, and one that may write every row."""
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    app = create_app(APIConfig(app_database_url=app_url, background_limit_enabled=True))
    rls = make_rls_engine(app_url)
    su = make_rls_engine(os.environ["DATABASE_URL"])

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    with TestClient(app) as client:
        app.state.verify_token = _verify
        with su.begin() as conn:
            for user in (_UID, _OTHER):
                conn.execute(
                    text("INSERT INTO users (id, email) VALUES (:i, :e) ON CONFLICT DO NOTHING"),
                    {"i": user, "e": f"{user}@x"},
                )
                conn.execute(
                    text(
                        "INSERT INTO credits (user_id, balance) VALUES (:i, 100) "
                        "ON CONFLICT (user_id) DO UPDATE SET balance = 100"
                    ),
                    {"i": user},
                )
        yield client, rls, su
        with su.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id IN (:a, :b)"), {"a": _UID, "b": _OTHER})
    rls.dispose()
    su.dispose()


def _charge(rls: Engine, user: str, reason: str, amount: int, key: str) -> None:
    token = current_user_id.set(user)  # the ledger writes as whoever is signed in
    try:
        capture_up_to_idempotent(
            rls_engine=rls,
            user_id=user,
            amount=amount,
            reason=reason,
            billing_key=key,
            cost_cents=float(amount),
            cost_basis="actual_openrouter",
        )
    finally:
        current_user_id.reset(token)


def _month(client: TestClient, user: str = _UID) -> dict[str, object]:
    response = client.get("/v1/me/usage/month", headers={"Authorization": f"Bearer {user}"})
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


def test_the_month_counts_my_charges_by_source(ctx: tuple[TestClient, Engine, Engine]) -> None:
    client, rls, _ = ctx
    _charge(rls, _UID, "task_leg_background:actual_openrouter", 4, "b3-1")
    _charge(rls, _UID, "task_leg_background:actual_openrouter", 4, "b3-1")  # a replay
    _charge(rls, _UID, "task_leg:actual_openrouter", 3, "b3-2")
    _charge(rls, _OTHER, "synthesis:actual_openrouter", 9, "b3-3")

    month = _month(client)

    spent = month["spent"]
    assert isinstance(spent, list)
    assert {s["source"]: s["credits"] for s in spent} == {"task_leg": 3, "task_leg_background": 4}
    assert month["background_used"] == 4
    assert month["month_credits"] == 300


def test_a_plan_whose_renewal_never_arrived_still_has_a_new_month(
    ctx: tuple[TestClient, Engine, Engine],
) -> None:
    """The paid period began on the first of a month long ago: this month began on the 1st."""
    client, rls, su = ctx
    _charge(rls, _UID, "synthesis:actual_openrouter", 5, "b3-old")
    _charge(rls, _UID, "synthesis:actual_openrouter", 2, "b3-new")
    now = datetime.now(UTC)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with su.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO subscription (user_id, plan_code, status, current_period_start) "
                "VALUES (:u, 'plus', 'active', :s) ON CONFLICT (user_id) DO UPDATE "
                "SET plan_code = 'plus', status = 'active', current_period_start = :s"
            ),
            {"u": _UID, "s": start.replace(year=start.year - 1)},
        )
        conn.execute(
            text(
                "UPDATE credit_transactions SET created_at = CAST(:s AS timestamptz) "
                "- INTERVAL '1 second' WHERE user_id = :u AND billing_key = 'b3-old'"
            ),
            {"s": start, "u": _UID},
        )

    month = _month(client)

    assert datetime.fromisoformat(str(month["month_start"])) == start
    assert month["background_used"] == 2
    assert month["month_credits"] == 2000


def test_lifting_the_limit_starts_my_waiting_work_and_nobody_elses(
    ctx: tuple[TestClient, Engine, Engine],
) -> None:
    """The choice and the jobs are written in one transaction, as the app's own role."""
    client, rls, su = ctx
    _charge(rls, _UID, "synthesis:actual_openrouter", 90, "b3-a")
    with su.begin() as conn:
        conn.execute(text("UPDATE credits SET balance = 100 WHERE user_id = :u"), {"u": _UID})
    _charge(rls, _UID, "synthesis:actual_openrouter", 60, "b3-b")
    until = datetime.now(UTC) + timedelta(days=40)
    for owner in (_UID, _OTHER):
        JobQueue(rls).enqueue(
            type="synthesis",
            owner_id=owner,
            payload={},
            idempotency_key=f"b3-held-{owner}",
            priority=HELD_PRIORITY,
            scheduled_at=until,
        )
    month = _month(client)
    assert month["paused_until"] is not None

    response = client.patch(
        "/v1/me/background-limit",
        json={"continue_month": month["month_start"]},
        headers={"Authorization": f"Bearer {_UID}"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["paused_until"] is None
    with su.begin() as conn:
        due = dict(
            conn.execute(
                text("SELECT owner_id, scheduled_at FROM jobs WHERE owner_id IN (:a, :b)"),
                {"a": _UID, "b": _OTHER},
            )
            .tuples()
            .all()
        )
    assert due[_UID] <= datetime.now(UTC)
    assert due[_OTHER] == until
