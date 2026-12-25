"""Migration 075 up, down and up again on real rows. Postgres only (CI)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from _erase_seed import row
from alembic import command
from alembic.config import Config
from persona.schema.persona import Persona
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_PRED = "074_approval_asked_in"
_HEAD = "075_shared_personas"
_TABLES = ("persona_shares", "persona_share_members", "persona_share_invites")
_FAST = {"connect_timeout": 5, "options": "-c lock_timeout=5000 -c statement_timeout=30000"}
_DOCUMENT = yaml.safe_dump(
    {"identity": {"name": "Astrid", "role": "guide", "background": "Knows the harbour."}}
)


def _config(url: str) -> Config:
    cfg = Config(str(_API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_API_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _reset(url: str) -> None:
    engine = create_engine(url, connect_args=_FAST)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()


@pytest.fixture
def at_head(database_url: str) -> Iterator[Engine]:
    _reset(database_url)
    command.upgrade(_config(database_url), _HEAD)
    engine = create_engine(database_url, connect_args=_FAST)
    yield engine
    engine.dispose()
    _reset(database_url)


def _all(engine: Engine, sql: str) -> list[Any]:
    with engine.begin() as conn:
        result = conn.execute(text(sql))
        return list(result.all()) if result.returns_rows else []


def _tables(engine: Engine) -> set[str]:
    found = _all(engine, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    return {r[0] for r in found} & set(_TABLES)


def _share(engine: Engine) -> None:
    with engine.begin() as conn:
        for user in ("ada", "bo"):
            row(conn, "users", id=user, email=f"{user}@example.test")
        row(conn, "personas", id="src", owner_id="ada", yaml=_DOCUMENT)
        row(conn, "persona_shares", id="s1", persona_id="src", owner_id="ada", owner_name="Ada")
        row(
            conn,
            "personas",
            id="copy",
            owner_id="bo",
            yaml=_DOCUMENT,
            shared_from="s1",
            shared_revision="r",
        )
        row(
            conn,
            "persona_share_members",
            id="m1",
            share_id="s1",
            member_id="bo",
            copy_id="copy",
            member_name="Bo",
            invite_hash="h",
        )
        for kind in ("identity", "self_facts", "worldview", "episodic"):
            conn.execute(
                text(
                    "INSERT INTO memory_chunks "
                    "(id, persona_id, kind, text, embedding, content_hash) VALUES "
                    "(:k, 'copy', :k, 'x', array_fill(0, ARRAY[384])::vector, :k)"
                ),
                {"k": kind},
            )


def test_every_table_forces_row_level_security(at_head: Engine) -> None:
    found = _all(
        at_head,
        "SELECT relname FROM pg_class WHERE relrowsecurity AND relforcerowsecurity "
        "AND relname LIKE 'persona_share%'",
    )
    assert {r[0] for r in found} == set(_TABLES)


def test_down_closes_the_copies_and_up_returns_the_tables(
    at_head: Engine, database_url: str
) -> None:
    _share(at_head)
    before = _all(at_head, "SELECT yaml FROM personas WHERE id = 'src'")
    command.downgrade(_config(database_url), _PRED)
    assert _tables(at_head) == set()
    columns = _all(
        at_head,
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'personas' "
        "AND column_name LIKE 'shared_%'",
    )
    assert columns == []
    [[document]] = _all(at_head, "SELECT yaml FROM personas WHERE id = 'copy'")
    assert "harbour" not in document
    assert Persona.model_validate(yaml.safe_load(document)).identity.name == "Astrid"
    kinds = _all(at_head, "SELECT kind FROM memory_chunks WHERE persona_id = 'copy'")
    assert [r[0] for r in kinds] == ["episodic"], "what the member told it stays"
    assert _all(at_head, "SELECT yaml FROM personas WHERE id = 'src'") == before
    # Without the trigger an ordinary write works on what is now an ordinary persona.
    _all(at_head, "UPDATE personas SET yaml = 'x' WHERE id = 'copy'")

    command.upgrade(_config(database_url), _HEAD)
    assert _tables(at_head) == set(_TABLES)


def test_where_a_copy_came_from_never_changes_for_any_role(at_head: Engine) -> None:
    _share(at_head)
    for value in ("NULL", "'s2'"):
        with pytest.raises(DBAPIError, match="stays one"):
            _all(
                at_head,
                f"UPDATE personas SET shared_from = {value}, shared_revision = NULL "
                "WHERE id = 'copy'",
            )
