"""The synthesis handler's last look holds the conversation until its marker commits (R9-352).

A delete that starts after the look waits for the job, so it finds the marker the job wrote.
The rows are held owner, persona, conversation: the order the erasures take them in, so a job
and an erasure never hold what the other waits for. This pins the statements; the race itself
is ``tests/integration/test_synthesis_exists_postgres.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona_api.jobs.handlers.synthesis import PgSynthesisRepository, SynthesisJobPayload
from sqlalchemy.dialects import postgresql

if TYPE_CHECKING:
    from sqlalchemy.sql import ClauseElement


class _Conn:
    def __init__(self) -> None:
        self.sql: list[str] = []

    def execute(self, stmt: ClauseElement) -> _Conn:
        self.sql.append(" ".join(str(stmt.compile(dialect=postgresql.dialect())).split()))
        return self

    def first(self) -> tuple[str]:
        return ("c1",)


def test_the_last_look_holds_owner_persona_then_conversation() -> None:
    conn = _Conn()
    payload = SynthesisJobPayload(
        interaction_kind="conversation", interaction_id="c1", persona_id="p1", high_water_mark=1
    )

    found = PgSynthesisRepository().exists(conn, owner_id="u1", payload=payload)  # type: ignore[arg-type]

    assert found is True
    assert [s.split(" FROM ")[1].split()[0] for s in conn.sql] == [
        "users",
        "personas",
        "conversations",
    ]
    assert all("FOR KEY SHARE" in s for s in conn.sql)
