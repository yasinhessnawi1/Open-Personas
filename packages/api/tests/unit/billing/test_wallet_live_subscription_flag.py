"""``GET /v1/me/wallet`` reports ``has_live_subscription`` from the stored row (R9-349).

The Billing page hides every plan checkout behind this flag, so the route must compute
it from the row rather than hard-code it: true only for a stored subscription id whose
status has not ended. A stale paid plan with no id (a late webhook after the
subscription ended), an ended status and a free row all read false, so none of those
users is sent to a portal with nothing to manage.

No DB and no Stripe: the row and the wallet snapshot are fixed by monkeypatching.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig, Edition
from persona_api.services import subscription_service

if TYPE_CHECKING:
    from collections.abc import Mapping

_DB = "postgresql+psycopg://super@localhost/persona_shell"
_APP_DB = "postgresql+psycopg://persona_app@localhost/persona_shell"


class _Snapshot:
    """A credits policy that only answers the wallet snapshot."""

    def wallet_snapshot(self, *, rls_engine: object, user_id: str) -> dict[str, object]:  # noqa: ARG002
        return {
            "total_balance": 500,
            "allowance_balance": 500,
            "allowance_period": None,
            "payg_lots": [],
        }


async def _verify(token: str) -> AuthenticatedUser:
    return AuthenticatedUser(id=token, email=None)


def _wallet(monkeypatch: pytest.MonkeyPatch, row: Mapping[str, object] | None) -> dict[str, object]:
    def _stored_row(_engine: object, *, user_id: str) -> Mapping[str, object] | None:
        assert user_id == "u1"
        return row

    monkeypatch.setattr(subscription_service, "get_subscription", _stored_row)
    app = create_app(APIConfig(database_url=_DB, app_database_url=_APP_DB, edition=Edition.cloud))
    app.state.verify_token = _verify  # type: ignore[attr-defined]
    app.state.rls_engine = None
    app.state.credits_policy = _Snapshot()
    resp = TestClient(app).get("/v1/me/wallet", headers={"Authorization": "Bearer u1"})
    assert resp.status_code == 200
    body: dict[str, object] = resp.json()
    return body


def _row(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "user_id": "u1",
        "plan_code": "plus",
        "status": "active",
        "stripe_customer_id": "cus_u1",
        "stripe_subscription_id": "sub_1",
        "cancel_at_period_end": False,
        "auto_topup_enabled": False,
        "current_period_end": None,
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(_row(), id="bound-and-active"),
        pytest.param(_row(status="past_due"), id="bound-and-past-due"),
        pytest.param(_row(cancel_at_period_end=True), id="cancelling-at-period-end"),
        pytest.param(_row(plan_code="free"), id="bound-before-the-plan-lands"),
    ],
)
def test_a_stored_subscription_that_has_not_ended_is_live(
    monkeypatch: pytest.MonkeyPatch, row: Mapping[str, object]
) -> None:
    assert _wallet(monkeypatch, row)["has_live_subscription"] is True


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(_row(stripe_subscription_id=None), id="stale-paid-plan-without-id"),
        pytest.param(_row(status="canceled"), id="ended-canceled"),
        pytest.param(_row(status="incomplete_expired"), id="ended-incomplete-expired"),
        pytest.param(
            _row(plan_code="free", stripe_subscription_id=None, status="canceled"),
            id="free-after-cancellation",
        ),
        pytest.param(_row(plan_code="free", stripe_subscription_id=None), id="free-row"),
        pytest.param(None, id="no-row"),
    ],
)
def test_a_stale_ended_or_free_row_is_not_live(
    monkeypatch: pytest.MonkeyPatch, row: Mapping[str, object] | None
) -> None:
    assert _wallet(monkeypatch, row)["has_live_subscription"] is False
