"""What a person decides about their limit for background work (R9-094).

The real app over the community engine, with real ledger rows that cross the real limit of the
Free plan (150 credits) and a real job that waits for the next month.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.jobs import JobState
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig, Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.engine import aware_utc
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import jobs as jobs_t
from persona_api.db.models import subscription as subscription_t
from persona_api.jobs.queue import HELD_PRIORITY, JobQueue
from persona_api.services import background_limit
from persona_api.services.background_limit import (
    CATCH_UP_WITHIN,
    BackgroundGate,
    month_usage,
    month_window,
)
from sqlalchemy import insert, select, update

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from fastapi import FastAPI
    from sqlalchemy import Engine

_OWNER = "user_choice"
_ROUTE = "/v1/me/background-limit"


async def _verify(token: str) -> AuthenticatedUser:
    return AuthenticatedUser(id=token, email=None)


@cache
def _app(edition: Edition, *, flag: bool) -> FastAPI:
    """One app for each setting: making it takes seconds, and only its engine differs."""
    app = create_app(
        APIConfig(
            edition=edition,
            background_limit_enabled=flag,
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
        )
    )
    app.state.verify_token = _verify
    return app


class _Person:
    """One person with a browser, a ledger, and work that waits for the next month."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.on = self.browser()

    def browser(self, *, edition: Edition = Edition.cloud, flag: bool = True) -> TestClient:
        app = _app(edition, flag=flag)
        app.state.rls_engine = self.engine  # no lifespan
        return TestClient(app, headers={"Authorization": f"Bearer {_OWNER}"})

    def spend(self, amount: int, *, at: datetime | None = None) -> None:
        with self.engine.begin() as conn:
            rows = len(conn.execute(select(credit_transactions_t.c.id)).all())
            conn.execute(
                insert(credit_transactions_t).values(
                    id=f"tx{rows}",
                    user_id=_OWNER,
                    delta=-amount,
                    reason="synthesis:estimate_static",
                    created_at=at or datetime.now(UTC),
                )
            )

    def hold(self, *keys: str, until: datetime | None = None) -> None:
        """Memory that waits for the next month.

        Later than what counts as due soon, which keeps its time when the limit is lifted. Three
        hours into the month was within that from 18:00 UTC on the last day of a month.
        """
        month_end = month_window(None, now=datetime.now(UTC)).end
        until = until or month_end + CATCH_UP_WITHIN + timedelta(hours=1)
        for key in keys:
            JobQueue(self.engine).enqueue(
                type="synthesis",
                owner_id=_OWNER,
                payload={},
                idempotency_key=key,
                priority=HELD_PRIORITY,
                scheduled_at=until,
            )

    def due(self) -> list[datetime]:
        with self.engine.begin() as conn:
            rows = conn.execute(
                select(jobs_t.c.scheduled_at)
                .where(jobs_t.c.state == JobState.QUEUED.value)
                .order_by(jobs_t.c.scheduled_at)
            ).scalars()
            return [at for at in map(aware_utc, rows) if at is not None]

    def waits(self) -> bool:
        """Whether every job still waits for the next month."""
        due = self.due()
        assert due
        return min(due) >= month_window(None, now=datetime.now(UTC)).end

    def may_start(self) -> bool:
        return BackgroundGate(self.engine).held_until(_OWNER, "c1") is None

    def month(self) -> dict[str, object]:
        response = self.on.get("/v1/me/usage/month")
        assert response.status_code == 200, response.text
        body: dict[str, object] = response.json()
        return body

    def choose(self, **choice: object) -> dict[str, object]:
        response = self.on.patch(_ROUTE, json=choice)
        assert response.status_code == 200, response.text
        body: dict[str, object] = response.json()
        return body

    def subscription(self) -> dict[str, object] | None:
        with self.engine.begin() as conn:
            row = conn.execute(select(subscription_t)).mappings().first()
        return None if row is None else dict(row)

    def paused_next_month(self) -> bool:
        """Whether the same spending pauses background work in the month after this one."""
        later = month_window(None, now=datetime.now(UTC)).end + timedelta(days=1)
        self.spend(150, at=later)
        usage = month_usage(
            self.engine, user_id=_OWNER, now=later + timedelta(hours=1), limited=True
        )
        return usage.paused_until is not None


@pytest.fixture(scope="module")
def empty_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The schema with one owner. Making it takes seconds, so each test copies it."""
    path = tmp_path_factory.mktemp("choice") / "empty.db"
    engine = make_community_engine(path)
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_OWNER, email="choice@example.com")
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.dispose()
    return path


@pytest.fixture
def person(empty_database: Path, tmp_path: Path) -> Iterator[_Person]:
    engine = make_community_engine(shutil.copy(empty_database, tmp_path / "choice.db"))
    yield _Person(engine)
    engine.dispose()


@pytest.fixture
def paused(person: _Person) -> _Person:
    """Somebody at their limit, with two pieces of work that wait. No subscription row yet."""
    person.spend(150)
    person.hold("a", "b")
    assert person.may_start() is False
    assert person.waits()
    return person


def test_the_month_says_where_the_limit_is_and_until_when_work_is_paused(person: _Person) -> None:
    person.spend(149)
    month = person.month()
    assert (month["limit"], month["limit_enabled"], month["paused_until"]) == (150, True, None)

    person.spend(1)
    month = person.month()
    assert month["background_used"] == 150
    assert month["paused_until"] == month["month_end"]


def test_continue_this_month_starts_waiting_work_at_once_and_ends_with_the_month(
    paused: _Person,
) -> None:
    month = paused.choose(continue_month=paused.month()["month_start"])

    assert month["paused_until"] is None
    assert month["limit_enabled"] is True  # the switch is another choice
    assert paused.may_start() is True
    first, second = paused.due()
    assert first <= datetime.now(UTC)
    assert second - first == timedelta(seconds=20)
    assert paused.paused_next_month() is True


def test_switching_the_limit_off_starts_waiting_work_at_once_and_stays(paused: _Person) -> None:
    month = paused.choose(enabled=False)

    assert (month["limit"], month["limit_enabled"], month["paused_until"]) == (150, False, None)
    assert paused.may_start() is True
    assert paused.due()[0] <= datetime.now(UTC)
    assert paused.paused_next_month() is False


def test_work_that_would_go_on_within_hours_starts_at_once_too(person: _Person) -> None:
    """On the last evening of a month, somebody who lifts the limit does not wait for the night."""
    person.spend(150)
    person.hold("a", until=datetime.now(UTC) + timedelta(hours=3))

    person.choose(enabled=False)

    assert person.due()[0] <= datetime.now(UTC)


def test_a_page_left_open_over_the_turn_of_the_month_does_not_lift_the_new_month(
    paused: _Person,
) -> None:
    start = month_window(None, now=datetime.now(UTC)).start
    last_month = month_window(None, now=start - timedelta(days=1)).start

    month = paused.choose(continue_month=last_month.isoformat())

    assert month["paused_until"] is not None
    assert paused.may_start() is False
    assert paused.waits()


def test_an_old_page_does_not_take_back_what_a_new_one_said(paused: _Person) -> None:
    start = month_window(None, now=datetime.now(UTC)).start
    paused.choose(continue_month=start.isoformat())

    old_page = month_window(None, now=start - timedelta(days=1)).start
    assert paused.choose(continue_month=old_page.isoformat())["paused_until"] is None
    assert paused.may_start() is True


def test_the_next_month_cannot_be_let_go_on_ahead_of_time(paused: _Person) -> None:
    paused.choose(continue_month=month_window(None, now=datetime.now(UTC)).end.isoformat())
    assert paused.paused_next_month() is True


def test_saying_it_twice_changes_nothing_more(paused: _Person) -> None:
    """Pressed twice, or in two tabs that both still show the pause."""
    start = paused.month()["month_start"]
    first = paused.choose(continue_month=start)
    due = paused.due()

    again = paused.choose(continue_month=start)
    assert {**again, "as_of": None} == {**first, "as_of": None}
    assert all(now <= before for now, before in zip(paused.due(), due, strict=True))
    paused.choose(enabled=False)
    assert paused.choose(enabled=False)["limit_enabled"] is False


def test_switching_it_on_again_pauses_new_work_and_leaves_started_work_alone(
    paused: _Person,
) -> None:
    paused.choose(enabled=False)
    started = paused.due()

    month = paused.choose(enabled=True)

    assert month["limit_enabled"] is True
    assert month["paused_until"] == month["month_end"]
    assert paused.may_start() is False
    assert paused.due() == started


def test_switching_off_and_on_keeps_the_month_they_let_go_on(paused: _Person) -> None:
    paused.choose(continue_month=paused.month()["month_start"])
    paused.choose(enabled=False)
    assert paused.choose(enabled=True)["paused_until"] is None


def test_a_choice_leaves_the_other_one_as_it_is(paused: _Person) -> None:
    paused.choose(enabled=False)
    assert paused.choose(continue_month=paused.month()["month_start"])["limit_enabled"] is False
    assert paused.choose()["limit_enabled"] is False


def test_an_upgrade_brings_a_new_month_with_its_own_limit(paused: _Person) -> None:
    paused.choose(continue_month=paused.month()["month_start"])
    now = datetime.now(UTC)
    with paused.engine.begin() as conn:
        conn.execute(
            update(subscription_t).values(
                plan_code="plus",
                current_period_start=now,
                current_period_end=now + timedelta(days=30),
            )
        )
    paused.spend(1000, at=now + timedelta(seconds=1))

    month = paused.month()
    assert month["limit"] == 1000
    assert month["paused_until"] is not None

    # Its start is not midnight: the page sends back the very text it was given.
    assert paused.choose(continue_month=month["month_start"])["paused_until"] is None


def test_work_that_cannot_be_started_leaves_the_choice_unsaved(
    paused: _Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored without starting anything, the button would be gone and the work would wait on."""

    def _broken(*_args: object, **_kwargs: object) -> int:
        raise RuntimeError("the queue is away")

    monkeypatch.setattr(background_limit, "release_held_on", _broken)
    with pytest.raises(RuntimeError):
        paused.on.patch(_ROUTE, json={"enabled": False})

    assert paused.month()["limit_enabled"] is True
    assert paused.waits()


def test_a_job_held_while_the_choice_was_being_stored_is_started_too(
    paused: _Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look for waiting jobs comes before the commit, and a worker can add one in between."""
    real, looks = background_limit.release_held_on, []

    def _late_job(*args: Any, **kwargs: Any) -> int:  # noqa: ANN401
        looks.append(datetime.now(UTC))
        return 0 if len(looks) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(background_limit, "release_held_on", _late_job)
    month = paused.choose(enabled=False)

    assert paused.due()[0] <= datetime.now(UTC)
    # The answer was read after all of it, so the page can tell it from an older one.
    assert datetime.fromisoformat(str(month["as_of"])) >= looks[-1]


def test_the_plans_own_time_stamp_is_left_to_the_billing_webhook(paused: _Person) -> None:
    long_ago = datetime(2026, 1, 1, tzinfo=UTC)
    paused.choose(enabled=True)  # makes the row
    with paused.engine.begin() as conn:
        conn.execute(update(subscription_t).values(updated_at=long_ago))

    paused.choose(enabled=False)

    row = paused.subscription()
    assert row is not None
    assert row["background_limit_off_at"] is not None
    assert aware_utc(row["updated_at"]) == long_ago  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "body",
    [
        {"continue_month": True},
        {"continue_month": "2026-12-01T00:00:00"},  # no time zone
        {"enabled": "perhaps"},
        {"limit": 1000},
    ],
)
def test_a_malformed_choice_is_refused(paused: _Person, body: dict[str, object]) -> None:
    assert paused.on.patch(_ROUTE, json=body).status_code == 422
    assert paused.subscription() is None


@pytest.mark.parametrize(
    ("edition", "flag"),
    [(Edition.cloud, False), (Edition.community, False), (Edition.community, True)],
)
def test_without_a_limit_nothing_is_shown_and_nothing_can_be_changed(
    paused: _Person,
    edition: Edition,
    flag: bool,  # noqa: FBT001
) -> None:
    browser = paused.browser(edition=edition, flag=flag)

    month = browser.get("/v1/me/usage/month").json()
    assert (month["limit"], month["limit_enabled"], month["paused_until"]) == (None, None, None)

    refused = browser.patch(_ROUTE, json={"enabled": False})
    assert refused.status_code == 404
    assert paused.subscription() is None
    assert paused.waits()


def test_it_needs_a_signed_in_person(paused: _Person) -> None:
    paused.on.headers.pop("Authorization")
    assert paused.on.patch(_ROUTE, json={"enabled": False}).status_code == 401
