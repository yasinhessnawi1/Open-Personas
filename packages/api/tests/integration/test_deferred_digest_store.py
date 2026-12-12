"""The deferred-digest sink: read, then mark what was shown (Spec A6, A6-D-10; R9-360).

The review reads the undelivered lines without marking them, builds its digest, and only then
marks the lines it showed, by id. A failed build so loses nothing, a line deferred during the
build stays undelivered, and two reviews at once may both show a line but never lose one.
Real Postgres: the RLS scope and the ``delivered_at IS NULL`` guard on the mark are the point
(a fake would not exercise them).
"""

# ruff: noqa: ARG001 (``migrated_engine`` is a dependency-ordering fixture param)
from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from persona_api.digest import DeferredDigestStore
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 7, 7, 6, 0, tzinfo=UTC)
_LATER = _NOW + timedelta(minutes=5)


@pytest.fixture
def app_engine(migrated_engine: Engine) -> Iterator[Engine]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set; skipping deferred-digest test")
    engine = create_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield engine
    engine.dispose()


def _seed(su: Engine, owner: str, persona: str) -> None:
    with su.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, :e)"), {"u": owner, "e": f"{owner}@x"}
        )
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :o, 'name: x')"),
            {"p": persona, "o": owner},
        )


def _contents(store: DeferredDigestStore, owner: str) -> list[str]:
    return [i.content for i in store.read_undelivered(owner)]


def test_read_returns_oldest_first_and_marks_nothing(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _seed(migrated_engine, "u", "p")
    store = DeferredDigestStore(app_engine)
    store.defer("u", "p", "checked fares", now=_LATER)
    store.defer("u", "p", "filed 3 receipts", now=_NOW)

    assert _contents(store, "u") == ["filed 3 receipts", "checked fares"]  # oldest first
    # R9-360: a read claims nothing, so a review whose build fails loses no line.
    assert _contents(store, "u") == ["filed 3 receipts", "checked fares"]


def test_mark_delivers_exactly_the_given_lines(migrated_engine: Engine, app_engine: Engine) -> None:
    _seed(migrated_engine, "u", "p")
    store = DeferredDigestStore(app_engine)
    store.defer("u", "p", "filed 3 receipts", now=_NOW)
    store.defer("u", "p", "checked fares", now=_NOW)
    shown = store.read_undelivered("u")
    # a line deferred while the review was being built is not in the shown set
    store.defer("u", "p", "arrived during the build", now=_LATER)

    assert store.mark_delivered("u", [i.id for i in shown], now=_LATER) == 2

    assert _contents(store, "u") == ["arrived during the build"]
    with migrated_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT content, delivered_at FROM deferred_digest WHERE owner_id = 'u'")
        ).all()
    assert dict(rows) == {
        "filed 3 receipts": _LATER,
        "checked fares": _LATER,
        "arrived during the build": None,
    }


def test_a_second_mark_changes_nothing(migrated_engine: Engine, app_engine: Engine) -> None:
    """Two reviews at once both showed the line; the second mark keeps the first time."""
    _seed(migrated_engine, "u", "p")
    store = DeferredDigestStore(app_engine)
    store.defer("u", "p", "filed 3 receipts", now=_NOW)
    ids = [i.id for i in store.read_undelivered("u")]

    assert store.mark_delivered("u", ids, now=_NOW) == 1
    assert store.mark_delivered("u", ids, now=_LATER) == 0
    with migrated_engine.connect() as conn:
        delivered_at = conn.execute(
            text("SELECT delivered_at FROM deferred_digest WHERE owner_id = 'u'")
        ).scalar_one()
    assert delivered_at == _NOW


def test_mark_with_no_ids_is_a_no_op(migrated_engine: Engine, app_engine: Engine) -> None:
    _seed(migrated_engine, "u", "p")
    store = DeferredDigestStore(app_engine)
    store.defer("u", "p", "filed 3 receipts", now=_NOW)

    assert store.mark_delivered("u", [], now=_NOW) == 0
    assert _contents(store, "u") == ["filed 3 receipts"]


def test_read_and_mark_are_owner_scoped(migrated_engine: Engine, app_engine: Engine) -> None:
    _seed(migrated_engine, "u_a", "p_a")
    _seed(migrated_engine, "u_b", "p_b")
    store = DeferredDigestStore(app_engine)
    store.defer("u_a", "p_a", "a's chatter", now=_NOW)
    store.defer("u_b", "p_b", "b's chatter", now=_NOW)
    b_ids = [i.id for i in store.read_undelivered("u_b")]

    assert _contents(store, "u_a") == ["a's chatter"]
    # owner a cannot mark owner b's line delivered, even by its id
    assert store.mark_delivered("u_a", b_ids, now=_NOW) == 0
    assert _contents(store, "u_b") == ["b's chatter"]


@pytest.mark.asyncio
async def test_two_reviews_at_once_lose_no_line(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """Two reviews (two tabs) both read before either marks: both show every line (the
    accepted trade), each line is marked by exactly one of them, and none is lost."""
    _seed(migrated_engine, "u", "p")
    store = DeferredDigestStore(app_engine)
    for i in range(20):
        store.defer("u", "p", f"line {i}", now=_NOW)
    every_line = sorted(f"line {i}" for i in range(20))

    a, b = await asyncio.gather(
        asyncio.to_thread(store.read_undelivered, "u"),
        asyncio.to_thread(store.read_undelivered, "u"),
    )
    marked = await asyncio.gather(
        asyncio.to_thread(store.mark_delivered, "u", [i.id for i in a], now=_NOW),
        asyncio.to_thread(store.mark_delivered, "u", [i.id for i in b], now=_NOW),
    )

    assert sorted(i.content for i in a) == every_line
    assert sorted(i.content for i in b) == every_line
    assert sum(marked) == 20  # each line marked by exactly one of the two
    assert store.read_undelivered("u") == []
