"""The subscription row says what Stripe says now, in whatever order the events come.

Two faults: a paid subscription was silently never applied when the webhook endpoint sends the
Stripe event shape of 2025-03-31 or later (R9-391), and events were applied without asking
which subscription they concern, so a late ``updated`` after ``deleted`` gave a paid plan back
for free and the end of an old subscription dropped a user who pays for another (R9-395).

The real store runs on in-memory SQLite and the real handlers on events built locally;
"Stripe" is :class:`_Stripe`, a list of subscriptions in the shape the installed SDK returns.
"""

# ruff: noqa: ANN401
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import stripe
from loguru import logger as _loguru_logger
from persona.billing import get_plan
from persona.billing.plans import entitled_plan_code
from persona_api.billing import WebhookContext, handlers
from persona_api.config import APIConfig, Edition
from persona_api.db.models import subscription as _sub_t
from persona_api.errors import SubscriptionSyncError
from persona_api.jobs.queue import JobQueue
from persona_api.services.background_limit import CATCH_UP_WITHIN, BackgroundGate
from sqlalchemy import create_engine, delete, event, insert, select, update

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sqlalchemy import Engine

_START = 1_767_225_600  # 2026-01-01
_MONTH = 31 * 86_400
_PLUS, _PRO, _UNKNOWN = "price_plus_test", "price_pro_test", "price_from_elsewhere"
_CONFIG = APIConfig(
    database_url="postgresql+psycopg://super@localhost/persona_shell",
    app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
    edition=Edition.cloud,
    billing_stripe_enabled=True,
    stripe_secret_key="sk_test_x",
    stripe_webhook_secret="whsec_x",
    stripe_price_plus=_PLUS,
    stripe_price_pro=_PRO,
)


def _sub(
    sub_id: str,
    *,
    price: str = _PLUS,
    status: str = "active",
    created: int = 1,
    start: int = _START,
    old_shape: bool = False,
) -> dict[str, Any]:
    period = {"current_period_start": start, "current_period_end": start + _MONTH}
    return {
        "id": sub_id,
        "object": "subscription",
        "customer": "cus_1",
        "status": status,
        "created": created,
        "cancel_at_period_end": False,
        "metadata": {"user_id": "u1"},
        "items": {
            "object": "list",
            "data": [
                {
                    "object": "subscription_item",
                    "price": {"id": price},
                    **({} if old_shape else period),
                }
            ],
        },
        **(period if old_shape else {}),
    }


def _invoice(
    *, price: str = _PLUS, old_shape: bool = False, user: str = "u1", subscription: str | None
) -> dict[str, Any]:
    invoice: dict[str, Any] = {
        "id": "in_1",
        "object": "invoice",
        "customer": "cus_1",
        "metadata": {},
    }
    details = {"metadata": {"user_id": user}}
    if old_shape:
        return {
            **invoice,
            "subscription": subscription,
            "subscription_details": details,
            "lines": {"data": [{"price": {"id": price}}]},
        }
    parent = {
        "type": "subscription_details",
        "subscription_details": {**details, "subscription": subscription},
    }
    pricing = {"type": "price_details", "price_details": {"price": price, "product": "prod_1"}}
    return {
        **invoice,
        "parent": parent if subscription else None,
        "lines": {"data": [{"pricing": pricing}]},
    }


class _Stripe:
    """The customer's subscriptions as Stripe holds them; no network."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, Any]] = {}
        #: The answers to "list the subscriptions" (an error) and "retrieve the customer".
        self.list_error: stripe.StripeError | None = None
        self.customer: dict[str, Any] | stripe.StripeError = {"id": "cus_1", "object": "customer"}
        self.calls: list[dict[str, Any]] = []
        #: Runs after the answer is taken and before the handler gets it.
        self.meanwhile: Callable[[], None] | None = None
        self.subscriptions = SimpleNamespace(list=self._list)
        self.customers = SimpleNamespace(retrieve=self._retrieve_customer)

    def hold(self, *subs: dict[str, Any]) -> None:
        self.held.update({s["id"]: s for s in subs})

    def end(self, sub_id: str) -> None:
        self.held[sub_id]["status"] = "canceled"

    def _list(self, *, params: dict[str, Any]) -> Any:
        self.calls.append(params)
        if self.list_error is not None:
            raise self.list_error
        assert params["customer"] == "cus_1"
        answer = stripe.ListObject.construct_from(
            {"object": "list", "has_more": False, "data": list(self.held.values())}, "sk_test_x"
        )
        if self.meanwhile is not None:
            self.meanwhile()
        return answer

    def _retrieve_customer(self, customer_id: str) -> Any:
        assert customer_id == "cus_1"
        if isinstance(self.customer, stripe.StripeError):
            raise self.customer
        return stripe.Customer.construct_from(self.customer, "sk_test_x")


class _Policy:
    def __init__(self) -> None:
        self.resets: list[dict[str, Any]] = []

    def reset_allowance_idempotent(self, **kwargs: Any) -> int:
        self.resets.append(kwargs)
        return 0


class _World:
    """One user with a Stripe customer, their row, and the webhook."""

    def __init__(self) -> None:
        self.engine: Engine = create_engine("sqlite://")
        clock = iter(range(1, 1000))

        def _now() -> str:
            # As Postgres now(): a later transaction reads a later time.
            moment = datetime(2026, 1, 1) + timedelta(microseconds=next(clock))  # noqa: DTZ001
            return moment.strftime("%Y-%m-%d %H:%M:%S.%f")

        @event.listens_for(self.engine, "connect")
        def _connect(connection: Any, _record: object) -> None:
            connection.create_function("now", 0, _now)

        _sub_t.create(self.engine)
        with self.engine.begin() as conn:
            conn.execute(
                insert(_sub_t).values(
                    user_id="u1",
                    stripe_customer_id="cus_1",
                    updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
        self.stripe = _Stripe()
        #: What the route hands the handlers as the Stripe client.
        self.client: Any = self.stripe
        self.policy = _Policy()
        self.config = _CONFIG

    def deliver(self, event_type: str, obj: dict[str, Any]) -> None:
        context = WebhookContext(
            rls_engine=self.engine,
            admin_engine=self.engine,
            credits_policy=self.policy,  # type: ignore[arg-type]  # the recording double
            config=self.config,
            stripe_client=self.client,
        )
        handlers.lifecycle_handlers()[event_type](
            stripe.Event.construct_from(
                {"id": "evt_1", "object": "event", "type": event_type, "data": {"object": obj}},
                "sk_test_x",
            ),
            context,
        )

    def checkout_completed(self, sub_id: str) -> None:
        self.deliver(
            "checkout.session.completed",
            {
                "object": "checkout.session",
                "mode": "subscription",
                "customer": "cus_1",
                "subscription": sub_id,
                "metadata": {"user_id": "u1"},
            },
        )

    def created(self, sub: dict[str, Any]) -> None:
        self.deliver("customer.subscription.created", sub)

    def updated(self, sub: dict[str, Any]) -> None:
        self.deliver("customer.subscription.updated", sub)

    def deleted(self, sub: dict[str, Any]) -> None:
        self.deliver("customer.subscription.deleted", {**sub, "status": "canceled"})

    def set_row(self, **values: Any) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(_sub_t).values(**values))

    @property
    def row(self) -> dict[str, Any]:
        with self.engine.begin() as conn:
            return dict(conn.execute(select(_sub_t)).mappings().one())

    @property
    def state(self) -> tuple[str, str, str | None]:
        row = self.row
        return row["plan_code"], row["status"], row["stripe_subscription_id"]


_FREE = ("free", "canceled", None)


@pytest.fixture
def world() -> Iterator[_World]:
    made = _World()
    yield made
    made.engine.dispose()


@pytest.fixture
def logged() -> Iterator[list[tuple[str, str, dict[str, Any]]]]:
    """Every WARNING and ERROR of the handlers, as ``(level, message, fields)``."""
    captured: list[tuple[str, str, dict[str, Any]]] = []

    def _capture(message: Any) -> None:
        record = message.record
        # Without the keys the logger adds itself.
        fields = {k: v for k, v in record["extra"].items() if k not in {"component", "_ctx"}}
        captured.append((record["level"].name, record["message"], fields))

    sink_id = _loguru_logger.add(
        _capture,
        level="WARNING",
        filter=lambda record: record["extra"].get("component") == "api.billing.handlers",
    )
    yield captured
    _loguru_logger.remove(sink_id)


# --- both event shapes ------------------------------------------------------------------


@pytest.mark.parametrize("old_shape", [False, True], ids=["new-shape", "old-shape"])
def test_a_paid_invoice_resets_the_allowance_in_either_shape(
    world: _World, old_shape: bool
) -> None:
    world.deliver("invoice.paid", _invoice(price=_PRO, old_shape=old_shape, subscription="sub_1"))

    (reset,) = world.policy.resets
    assert reset["allowance"] == get_plan("pro").included_allowance_credits
    assert reset["billing_key"] == "in_1"
    assert reset["user_id"] == "u1"


@pytest.mark.parametrize("old_shape", [False, True], ids=["new-shape", "old-shape"])
def test_an_invoice_stamped_for_another_user_is_refused_in_either_shape(
    world: _World, old_shape: bool
) -> None:
    world.deliver(
        "invoice.paid", _invoice(old_shape=old_shape, user="u_other", subscription="sub_1")
    )

    assert world.policy.resets == []


@pytest.mark.parametrize("old_shape", [False, True], ids=["new-shape", "old-shape"])
def test_plan_and_period_are_stored_from_either_shape(world: _World, old_shape: bool) -> None:
    sub = _sub("sub_1", price=_PRO, old_shape=old_shape)
    world.stripe.hold(sub)

    world.updated(sub)

    assert world.state == ("pro", "active", "sub_1")
    # SQLite gives naive datetimes back.
    assert world.row["current_period_start"] == datetime(2026, 1, 1)  # noqa: DTZ001
    assert world.row["current_period_end"] == datetime(2026, 2, 1)  # noqa: DTZ001


# --- every order of events --------------------------------------------------------------


def test_a_late_updated_after_deleted_does_not_give_the_plan_back(world: _World) -> None:
    sub = _sub("sub_1")
    world.stripe.hold(sub)
    world.checkout_completed("sub_1")
    late = dict(sub)
    world.stripe.end("sub_1")

    world.deleted(sub)
    world.updated(late)

    assert late["status"] == "active", "the late event itself still says active"
    assert world.state == _FREE
    assert world.row["current_period_end"] is None, "nothing renews any more"


def test_the_end_of_an_old_subscription_keeps_the_one_still_paid_for(world: _World) -> None:
    old, new = _sub("sub_old"), _sub("sub_new", price=_PRO, created=2)
    world.stripe.hold(old, new)
    world.checkout_completed("sub_new")
    world.stripe.end("sub_old")

    world.deleted(old)

    assert world.state == ("pro", "active", "sub_new")


def test_the_end_of_the_newer_subscription_falls_back_to_the_older_one(world: _World) -> None:
    # Its period began earlier than the stored one: the row must not hold that against it.
    old, new = _sub("sub_old"), _sub("sub_new", price=_PRO, created=2, start=_START + 86_400)
    world.stripe.hold(old, new)
    world.checkout_completed("sub_new")
    world.stripe.end("sub_new")

    world.deleted(new)

    assert world.state == ("plus", "active", "sub_old")


def test_updated_before_checkout_completed_applies_the_plan(world: _World) -> None:
    """No subscription id is stored yet; the payer must still get the plan at once."""
    sub = _sub("sub_1")
    world.stripe.hold(sub)

    world.updated(sub)
    after_updated = world.state
    world.checkout_completed("sub_1")

    assert after_updated == ("plus", "active", "sub_1")
    assert world.state == ("plus", "active", "sub_1")


def test_invoice_paid_before_checkout_completed_gives_allowance_and_plan(world: _World) -> None:
    world.stripe.hold(_sub("sub_1"))

    world.deliver("invoice.paid", _invoice(subscription="sub_1"))
    world.checkout_completed("sub_1")

    assert len(world.policy.resets) == 1
    assert world.state == ("plus", "active", "sub_1")


def test_checkout_completed_alone_applies_the_plan(world: _World) -> None:
    world.stripe.hold(_sub("sub_1", price=_PRO))

    world.checkout_completed("sub_1")

    assert world.state == ("pro", "active", "sub_1")


def test_a_subscription_made_by_hand_in_stripe_gives_its_plan(world: _World) -> None:
    """No checkout session and no stamp of ours: ``created`` is the only event about it."""
    sub = {**_sub("sub_1", price=_PRO), "metadata": {}}
    world.stripe.hold(sub)

    world.created(sub)

    assert world.state == ("pro", "active", "sub_1")
    assert world.row["current_period_end"] == datetime(2026, 2, 1)  # noqa: DTZ001


def test_created_before_the_first_payment_gives_no_plan_yet(world: _World) -> None:
    unpaid = _sub("sub_1", status="incomplete")
    world.stripe.hold(unpaid)

    world.created(unpaid)
    before = world.state
    world.stripe.hold(_sub("sub_1"))
    world.updated(_sub("sub_1"))

    assert before == _FREE
    assert world.state == ("plus", "active", "sub_1")


def test_a_late_created_after_the_end_does_not_give_the_plan_back(world: _World) -> None:
    sub = _sub("sub_1")
    world.stripe.hold(sub)
    late = dict(sub)
    world.stripe.end("sub_1")

    world.created(late)

    assert late["status"] == "active", "the late event itself still says active"
    assert world.state == _FREE


def test_a_plan_change_on_the_same_subscription_is_applied(world: _World) -> None:
    world.stripe.hold(_sub("sub_1"))
    world.checkout_completed("sub_1")
    changed = _sub("sub_1", price=_PRO)
    world.stripe.hold(changed)

    world.updated(changed)

    assert world.state == ("pro", "active", "sub_1")


@pytest.mark.parametrize(
    ("limited", "room_again", "released"), [(True, True, 1), (True, False, 0), (False, True, 0)]
)
def test_an_upgrade_starts_the_background_work_that_waited(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    limited: bool,
    room_again: bool,
    released: int,
) -> None:
    """R9-094. What comes due within the hours of a catch-up keeps its time: at a renewal the
    credits only come with the invoice."""
    asked: list[tuple[str, timedelta]] = []

    def _release(_self: object, owner: str, *, now: datetime, due_after: datetime) -> int:
        asked.append((owner, due_after - now))
        return 1

    until = None if room_again else datetime(2026, 2, 1, tzinfo=UTC)
    monkeypatch.setattr(BackgroundGate, "held_until", lambda *_: until)
    monkeypatch.setattr(JobQueue, "release_held", _release)
    world.config = _CONFIG.model_copy(update={"background_limit_enabled": limited})
    world.stripe.hold(_sub("sub_1", price=_PRO))

    world.updated(_sub("sub_1"))

    assert asked == [("u1", CATCH_UP_WITHIN)] * released


def test_work_that_cannot_be_released_does_not_cost_the_plan(world: _World) -> None:
    world.config = _CONFIG.model_copy(update={"background_limit_enabled": True})
    world.stripe.hold(_sub("sub_1", price=_PRO))

    world.updated(_sub("sub_1"))  # there is no jobs table here

    assert world.state == ("pro", "active", "sub_1")


def test_an_older_event_of_the_same_period_does_not_undo_a_plan_change(world: _World) -> None:
    before = _sub("sub_1")
    world.stripe.hold(_sub("sub_1", price=_PRO))

    world.updated(before)

    assert world.state == ("pro", "active", "sub_1")


def test_buying_again_after_a_cancellation_stores_the_new_subscription(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    first = _sub("sub_1", start=_START + _MONTH)
    world.stripe.hold(first)
    world.checkout_completed("sub_1")
    world.stripe.end("sub_1")
    world.deleted(first)
    assert world.state == _FREE
    # An earlier period than the ended one had: the row must not hold that against it.
    second = _sub("sub_2", created=2, start=_START)
    world.stripe.hold(second)

    world.updated(second)
    world.checkout_completed("sub_2")
    world.deleted(first)  # and the old end once more

    assert world.state == ("plus", "active", "sub_2")
    assert logged == [], "the ended one is no second subscription"


def test_a_failed_payment_makes_the_subscription_past_due_and_keeps_the_plan(
    world: _World,
) -> None:
    world.stripe.hold(_sub("sub_1", status="past_due"))

    world.deliver("invoice.payment_failed", _invoice(subscription="sub_1"))

    assert world.state == ("plus", "past_due", "sub_1")
    assert world.policy.resets == []


def test_a_late_payment_failure_after_the_payment_went_through_changes_nothing(
    world: _World,
) -> None:
    world.stripe.hold(_sub("sub_1"))

    world.deliver("invoice.payment_failed", _invoice(subscription="sub_1"))

    assert world.state == ("plus", "active", "sub_1")


def test_a_paid_up_subscription_wins_over_a_newer_unpaid_one(world: _World) -> None:
    world.stripe.hold(_sub("sub_1"), _sub("sub_2", price=_PRO, status="past_due", created=2))

    world.updated(_sub("sub_2"))

    assert world.state == ("plus", "active", "sub_1")


def test_a_plan_of_ours_wins_over_a_newer_subscription_we_do_not_know(world: _World) -> None:
    world.stripe.hold(_sub("sub_1"), _sub("sub_2", price=_UNKNOWN, created=2))

    world.updated(_sub("sub_2", price=_UNKNOWN))

    assert world.state == ("plus", "active", "sub_1")


def test_a_subscription_stamped_for_another_user_writes_nothing(world: _World) -> None:
    """The customer is ours, the stamp on the subscription names somebody else: refused."""
    sub = {**_sub("sub_1"), "metadata": {"user_id": "u_other"}}
    world.stripe.hold(sub)
    before = world.row

    world.updated(sub)

    assert world.row == before
    assert world.stripe.calls == []


def test_a_listed_subscription_stamped_for_another_user_is_never_chosen(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    """It sits on this customer and is newer, but the user's own event must not store it."""
    mine = _sub("sub_1")
    foreign = {**_sub("sub_2", price=_PRO, created=2), "metadata": {"user_id": "u_other"}}
    world.stripe.hold(mine, foreign)

    world.updated(mine)
    with_mine = world.state
    world.stripe.end("sub_1")
    world.deleted(mine)

    assert with_mine == ("plus", "active", "sub_1")
    assert world.state == _FREE, "with the own one ended, the other user's is no substitute"
    assert logged == []


def test_a_listed_subscription_without_a_stamp_counts_as_the_customers_own(world: _World) -> None:
    by_hand = {**_sub("sub_2", price=_PRO, created=2), "metadata": {}}
    world.stripe.hold(_sub("sub_1"), by_hand)

    world.updated(_sub("sub_1"))

    assert world.state == ("pro", "active", "sub_2")


def test_a_subscription_is_the_plan_only_once_its_first_payment_went_through(
    world: _World,
) -> None:
    sub = _sub("sub_1", status="incomplete")
    world.stripe.hold(sub)

    world.deliver("invoice.payment_failed", _invoice(subscription="sub_1"))
    before = world.state
    world.stripe.hold({**sub, "status": "active"})
    world.checkout_completed("sub_1")

    assert before == _FREE
    assert world.state == ("plus", "active", "sub_1")


@pytest.mark.parametrize(
    ("fields", "ends"),
    [
        pytest.param({"cancel_at_period_end": True}, True, id="flag"),
        pytest.param({"cancel_at": _START + _MONTH}, True, id="date-of-the-period-end"),
        pytest.param({"cancel_at": _START + _MONTH // 2}, True, id="date-before-the-period-end"),
        pytest.param({"cancel_at": _START + 2 * _MONTH}, False, id="date-after-a-renewal"),
        pytest.param({}, False, id="renews"),
    ],
)
def test_a_cancellation_at_the_period_end_is_stored_however_stripe_says_it(
    world: _World, fields: dict[str, Any], ends: bool
) -> None:
    sub = {**_sub("sub_1"), **fields}
    world.stripe.hold(sub)

    world.updated(sub)

    assert world.state == ("plus", "active", "sub_1"), "paid until then"
    assert world.row["cancel_at_period_end"] is ends


# --- a customer who has a subscription already ---------------------------------------------


@pytest.fixture
def subscriber(world: _World) -> _World:
    """The world after a first purchase of Plus."""
    world.stripe.hold(_sub("sub_1"))
    world.checkout_completed("sub_1")
    assert world.state == ("plus", "active", "sub_1")
    return world


def test_a_subscriber_whose_card_fails_loses_the_plan_until_it_is_paid(
    subscriber: _World,
) -> None:
    def _entitled() -> str:
        return entitled_plan_code(subscriber.row["plan_code"], subscriber.row["status"])

    subscriber.stripe.hold(_sub("sub_1", status="past_due"))
    subscriber.deliver("invoice.payment_failed", _invoice(subscription="sub_1"))
    unpaid = (subscriber.state, _entitled())
    subscriber.stripe.hold(_sub("sub_1"))
    subscriber.updated(_sub("sub_1"))

    assert unpaid == (("plus", "past_due", "sub_1"), "free")
    assert (subscriber.state, _entitled()) == (("plus", "active", "sub_1"), "plus")


def test_a_renewal_stores_the_new_period(subscriber: _World) -> None:
    renewed = _sub("sub_1", start=_START + _MONTH)
    subscriber.stripe.hold(renewed)

    subscriber.updated(renewed)

    assert subscriber.row["current_period_start"] == datetime(2026, 2, 1)  # noqa: DTZ001
    assert subscriber.row["current_period_end"] == datetime(2026, 3, 4)  # noqa: DTZ001


def test_a_subscriber_can_cancel_and_take_it_back(subscriber: _World) -> None:
    leaving = {**_sub("sub_1"), "cancel_at_period_end": True}
    subscriber.stripe.hold(leaving)
    subscriber.updated(leaving)
    cancelled = subscriber.row["cancel_at_period_end"]
    subscriber.stripe.hold(_sub("sub_1"))

    subscriber.updated(_sub("sub_1"))

    assert cancelled is True
    assert subscriber.row["cancel_at_period_end"] is False


def test_nothing_is_left_on_the_row_of_a_subscription_that_ended(subscriber: _World) -> None:
    leaving = {**_sub("sub_1"), "cancel_at_period_end": True}
    subscriber.stripe.hold(leaving)
    subscriber.updated(leaving)
    subscriber.stripe.end("sub_1")

    subscriber.deleted(leaving)

    row = subscriber.row
    assert subscriber.state == _FREE
    assert (row["current_period_start"], row["current_period_end"]) == (None, None)
    assert row["cancel_at_period_end"] is False


# --- every status Stripe has ----------------------------------------------------------------


@pytest.mark.parametrize("status", ["active", "trialing", "past_due", "unpaid", "paused"])
def test_a_subscription_that_has_begun_is_stored_with_stripes_own_status(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]], status: str
) -> None:
    sub = _sub("sub_1", price=_PRO, status=status)
    world.stripe.hold(sub)

    world.updated(sub)

    assert world.state == ("pro", status, "sub_1")
    assert logged == []


@pytest.mark.parametrize("status", ["incomplete", "incomplete_expired", "canceled"])
def test_a_subscription_that_never_began_or_is_over_leaves_the_row_free(
    world: _World, status: str
) -> None:
    sub = _sub("sub_1", price=_PRO, status=status)
    world.stripe.hold(sub)

    world.updated(sub)

    assert world.state == _FREE


def test_a_trial_counts_as_paid_up_beside_a_newer_unpaid_one(world: _World) -> None:
    world.stripe.hold(
        _sub("sub_1", status="trialing"), _sub("sub_2", price=_PRO, status="past_due", created=2)
    )

    world.updated(_sub("sub_1"))

    assert world.state == ("plus", "trialing", "sub_1")


def test_an_unfinished_purchase_beside_a_paid_one_changes_nothing(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    world.stripe.hold(_sub("sub_1"), _sub("sub_2", price=_PRO, status="incomplete", created=2))

    world.updated(_sub("sub_2"))

    assert world.state == ("plus", "active", "sub_1")
    assert logged == [], "nothing is billing twice"


def test_an_unpaid_plan_of_ours_wins_over_a_paid_subscription_we_do_not_know(
    world: _World,
) -> None:
    world.stripe.hold(_sub("sub_1", status="past_due"), _sub("sub_2", price=_UNKNOWN, created=2))

    world.updated(_sub("sub_1"))

    assert world.state == ("plus", "past_due", "sub_1")


def test_only_the_row_of_the_resolved_user_is_written(world: _World) -> None:
    """The write names the user itself; in Postgres row level security holds it as well."""
    with world.engine.begin() as conn:
        same = conn.execute(select(_sub_t.c.updated_at)).scalar_one()
        conn.execute(
            insert(_sub_t).values(
                user_id="u2", stripe_customer_id="cus_2", updated_at=same.replace(tzinfo=UTC)
            )
        )
    world.stripe.hold(_sub("sub_1"))

    world.updated(_sub("sub_1"))

    with world.engine.begin() as conn:
        rows = conn.execute(select(_sub_t.c.user_id, _sub_t.c.plan_code)).all()
    assert {(user, plan) for user, plan in rows} == {("u1", "plus"), ("u2", "free")}


# --- failures lead to a retry, never to a lost event ----------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(stripe.APIConnectionError("stripe is down"), id="no-connection"),
        pytest.param(stripe.RateLimitError("slow down"), id="rate-limit"),
        pytest.param(stripe.AuthenticationError("bad key"), id="key-refused"),
        pytest.param(
            stripe.InvalidRequestError("bad", param="x", code="parameter_invalid_empty"),
            id="bad-request",
        ),
    ],
)
def test_a_failed_read_raises_and_leaves_the_row_alone(
    world: _World, error: stripe.StripeError
) -> None:
    """The error leaves the handler (a 5xx), so Stripe delivers the event again."""
    sub = _sub("sub_1")
    world.stripe.hold(sub)
    world.checkout_completed("sub_1")
    before = world.row
    world.stripe.list_error = error

    with pytest.raises(type(error)):
        world.deleted(sub)

    assert world.row == before


def _no_such_customer() -> stripe.InvalidRequestError:
    return stripe.InvalidRequestError(
        "No such customer: 'cus_1'", param="customer", code="resource_missing", http_status=400
    )


def test_a_customer_deleted_at_stripe_has_no_subscription_left(world: _World) -> None:
    sub = _sub("sub_1")
    world.stripe.hold(sub)
    world.checkout_completed("sub_1")
    world.stripe.list_error = _no_such_customer()
    world.stripe.customer = {"id": "cus_1", "object": "customer", "deleted": True}

    world.deleted(sub)

    assert world.state == _FREE


@pytest.mark.parametrize(
    "customer",
    [
        pytest.param(_no_such_customer(), id="missing-too-as-with-a-key-for-the-wrong-mode"),
        pytest.param({"id": "cus_1", "object": "customer"}, id="still-there"),
        pytest.param(
            {"id": "cus_1", "object": "customer", "deleted": False}, id="says-it-is-not-deleted"
        ),
        pytest.param(stripe.APIConnectionError("stripe is down"), id="no-answer"),
        pytest.param(stripe.AuthenticationError("bad key"), id="key-refused"),
    ],
)
def test_a_missing_customer_that_stripe_does_not_call_deleted_keeps_the_plan(
    world: _World, customer: dict[str, Any] | stripe.StripeError
) -> None:
    sub = _sub("sub_1")
    world.stripe.hold(sub)
    world.checkout_completed("sub_1")
    before = world.row
    world.stripe.list_error = _no_such_customer()
    world.stripe.customer = customer

    with pytest.raises(stripe.StripeError):
        world.updated(sub)

    assert world.row == before
    assert world.state == ("plus", "active", "sub_1")


def test_a_deleted_customer_does_not_excuse_another_failure(world: _World) -> None:
    """Only "no such customer" leads to the question; a refused key never does."""
    world.stripe.list_error = stripe.AuthenticationError("bad key", http_status=401)
    world.stripe.customer = {"id": "cus_1", "object": "customer", "deleted": True}
    before = world.row

    with pytest.raises(stripe.AuthenticationError):
        world.updated(_sub("sub_1"))

    assert world.row == before


def test_without_a_stripe_client_the_event_is_not_swallowed(world: _World) -> None:
    world.client = None

    with pytest.raises(SubscriptionSyncError):
        world.updated(_sub("sub_1"))


def test_a_write_by_another_webhook_meanwhile_makes_this_one_ask_again(world: _World) -> None:
    """This one read "active"; the subscription ended and the row was freed before it wrote."""
    sub = _sub("sub_1")
    world.stripe.hold(sub)

    def _the_other_webhook() -> None:
        world.stripe.meanwhile = None
        world.stripe.end("sub_1")
        world.deleted(sub)

    world.stripe.meanwhile = _the_other_webhook

    world.updated(sub)

    assert world.state == _FREE
    assert len(world.stripe.calls) == 3, "the other webhook's read, and this one's two"


def test_a_row_that_never_settles_is_left_to_a_retry(world: _World) -> None:
    ticks = iter(range(1, 100))

    def _someone_writes() -> None:
        world.set_row(updated_at=datetime(2027, 1, 1, tzinfo=UTC) + timedelta(days=next(ticks)))

    world.stripe.hold(_sub("sub_1"))
    world.stripe.meanwhile = _someone_writes

    with pytest.raises(SubscriptionSyncError):
        world.updated(_sub("sub_1"))

    assert len(world.stripe.calls) == 3


def test_an_account_erased_while_stripe_is_read_is_not_retried(world: _World) -> None:
    """There is no row to write any more: an error would make Stripe retry it for days."""

    def _erase() -> None:
        with world.engine.begin() as conn:
            conn.execute(delete(_sub_t))

    world.stripe.hold(_sub("sub_1"))
    world.stripe.meanwhile = _erase

    world.updated(_sub("sub_1"))

    with world.engine.begin() as conn:
        assert conn.execute(select(_sub_t)).all() == []


# --- never silent -----------------------------------------------------------------------


@pytest.mark.parametrize("old_shape", [False, True], ids=["new-shape", "old-shape"])
def test_a_paid_subscription_invoice_without_a_plan_is_a_warning(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]], old_shape: bool
) -> None:
    world.deliver(
        "invoice.paid", _invoice(price=_UNKNOWN, old_shape=old_shape, subscription="sub_1")
    )

    assert world.policy.resets == []
    ((level, message, extra),) = logged
    assert level == "WARNING"
    assert "matches no plan" in message
    assert extra == {
        "user_id": "u1",
        "invoice_id": "in_1",
        "subscription_id": "sub_1",
        "price_id": _UNKNOWN,
    }


def test_an_invoice_of_a_customer_who_is_not_ours_is_not_a_warning(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    invoice = _invoice(price=_UNKNOWN, subscription="sub_9")

    world.deliver("invoice.paid", {**invoice, "customer": "cus_9"})

    assert logged == []


def test_a_one_off_invoice_without_a_plan_is_not_a_warning(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    world.deliver("invoice.paid", _invoice(price=_UNKNOWN, subscription=None))

    assert logged == []


def test_a_subscription_on_an_unknown_price_grants_no_plan_and_is_a_warning(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    sub = _sub("sub_1", price=_UNKNOWN)
    world.stripe.hold(sub)
    world.set_row(plan_code="pro")  # left by something else than this subscription

    world.updated(sub)

    assert world.state == ("free", "active", "sub_1")
    ((level, _message, extra),) = logged
    assert level == "WARNING"
    assert extra == {"user_id": "u1", "subscription_id": "sub_1", "price_id": _UNKNOWN}


def test_a_price_that_left_the_config_does_not_take_the_plan_away(world: _World) -> None:
    sub = _sub("sub_1", price=_UNKNOWN)
    world.stripe.hold(sub)
    world.set_row(plan_code="pro", stripe_subscription_id="sub_1")

    world.updated(sub)

    assert world.state == ("pro", "active", "sub_1")


def test_a_subscription_without_a_period_still_gives_the_plan_and_is_a_warning(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    sub = _sub("sub_1", start=0)
    del sub["items"]["data"][0]["current_period_end"]
    world.stripe.hold(sub)

    world.updated(sub)

    assert world.state == ("plus", "active", "sub_1")
    assert [entry[0] for entry in logged] == ["WARNING"]


def test_two_live_subscriptions_are_an_error_with_both_ids(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    """R9-349: flagged for a human; the newest is stored and nothing is cancelled."""
    world.stripe.hold(_sub("sub_old"), _sub("sub_new", created=2))

    world.checkout_completed("sub_new")

    assert world.state == ("plus", "active", "sub_new")
    ((level, message, extra),) = logged
    assert level == "ERROR"
    assert "second subscription" in message
    assert extra == {
        "user_id": "u1",
        "stored_subscription_id": "sub_new",
        "other_subscription_ids": ["sub_old"],
    }


def test_an_ordinary_purchase_logs_no_warning(
    world: _World, logged: list[tuple[str, str, dict[str, Any]]]
) -> None:
    world.stripe.hold(_sub("sub_1"))

    world.updated(_sub("sub_1"))
    world.deliver("invoice.paid", _invoice(subscription="sub_1"))
    world.checkout_completed("sub_1")

    assert logged == []


def test_a_pack_session_leaves_a_subscribers_row_alone(world: _World) -> None:
    """R9-349 review: a pack checkout completes here too and has no subscription."""
    world.set_row(plan_code="plus", status="past_due", stripe_subscription_id="sub_1")

    world.deliver(
        "checkout.session.completed",
        {
            "object": "checkout.session",
            "mode": "payment",
            "customer": "cus_1",
            "subscription": None,
            "payment_intent": "pi_pack_1",
            "metadata": {"user_id": "u1", "payg_credits": "500"},
        },
    )

    assert world.state == ("plus", "past_due", "sub_1")
    assert world.stripe.calls == []
