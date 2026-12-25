"""The synthesis job's last look before its marker locks what a delete needs (R9-352).

No DB: the statements are read as Postgres would get them. That they make a delete wait, and
that nothing deadlocks, is proven in ``tests/integration/test_synthesis_exists_postgres.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona_api.jobs.handlers.synthesis import PgSynthesisRepository, SynthesisJobPayload
from sqlalchemy.dialects import postgresql

if TYPE_CHECKING:
    from sqlalchemy import Executable


class _Found:
    def first(self) -> tuple[str]:
        return ("conv_1",)


class _Recorder:
    """A connection that answers every read with a row and keeps its SQL."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    def execute(self, statement: Executable) -> _Found:
        self.sql.append(str(statement.compile(dialect=postgresql.dialect())))  # type: ignore[attr-defined]
        return _Found()


def test_the_look_holds_owner_persona_and_conversation_in_the_erasures_order() -> None:
    conn = _Recorder()
    payload = SynthesisJobPayload(
        interaction_kind="conversation",
        interaction_id="conv_1",
        persona_id="persona_1",
        high_water_mark=1,
    )

    assert PgSynthesisRepository().exists(conn, owner_id="u1", payload=payload)  # type: ignore[arg-type]

    locked = [sql.split("FROM ")[1].split()[0] for sql in conn.sql]
    assert locked == ["users", "personas", "conversations"]
    assert all("FOR KEY SHARE" in sql for sql in conn.sql)
