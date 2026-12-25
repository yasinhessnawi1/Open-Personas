"""The memory of received emails on Postgres, under row-level security (R9-415)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from persona_api.middleware.rls_context import current_user_id
from persona_connectors.email.inbox import OpenEmail
from persona_connectors.infra import PostgresReceivedEmailStore
from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_A = OpenEmail(owner_id="user_a", message_key="k1", reply_to="a@example.com", subject="One\x00")
_B = replace(_A, owner_id="user_b", reply_to="b@example.com")


@pytest.fixture
def store(app_engine: Engine, migrated_engine: Engine) -> PostgresReceivedEmailStore:
    return PostgresReceivedEmailStore(rls_engine=app_engine, dispatch_engine=migrated_engine)


def test_a_mail_is_taken_once_for_each_owner(store: PostgresReceivedEmailStore) -> None:
    assert store.take(_A, now=_NOW)
    assert not store.take(_A, now=_NOW)
    assert store.take(_B, now=_NOW)


def test_a_finished_mail_is_no_longer_open_and_stays_known(
    store: PostgresReceivedEmailStore,
) -> None:
    store.take(_A, now=_NOW)
    store.take(_B, now=_NOW)
    store.finish(owner_id="user_a", message_key="k1")
    assert store.left_open(before=_NOW) == []
    assert store.left_open(before=_NOW + timedelta(seconds=1)) == [replace(_B, subject="One")]
    assert not store.take(_A, now=_NOW)


def test_only_old_mails_are_forgotten(store: PostgresReceivedEmailStore) -> None:
    store.take(_A, now=_NOW)
    store.take(_B, now=_NOW + timedelta(days=1))
    store.forget(before=_NOW + timedelta(hours=1))
    assert store.take(_A, now=_NOW)
    assert not store.take(_B, now=_NOW)


def test_an_owner_sees_only_their_own_mails(
    store: PostgresReceivedEmailStore, app_engine: Engine
) -> None:
    store.take(_A, now=_NOW)
    store.take(_B, now=_NOW)
    token = current_user_id.set("user_a")
    try:
        with app_engine.connect() as conn:
            owners = conn.execute(text("SELECT owner_id FROM connector_received_emails")).all()
    finally:
        current_user_id.reset(token)
    assert [owner for (owner,) in owners] == ["user_a"]
