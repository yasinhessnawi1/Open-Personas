"""Let the community engine give rows an id where Postgres does.

``build_community_metadata`` gives those ids on the client, but the services insert through the
canonical tables, which leave them to Postgres. The self-hosted edition never writes such a row
that way; a test that runs a cloud path on SQLite does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy import Engine


def ids_by_default(engine: Engine, *tables: str) -> None:
    """Postgres gives these rows an id itself. The same here, so the real writes can run."""
    with engine.begin() as conn:
        for table in tables:
            made_by = (
                conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL"
                    " ORDER BY type DESC",  # the table, then its indexes
                    (table,),
                )
                .scalars()
                .all()
            )
            conn.exec_driver_sql(f"DROP TABLE {table}")
            for sql in made_by:
                conn.exec_driver_sql(
                    sql.replace(
                        "\tid TEXT NOT NULL",
                        "\tid TEXT DEFAULT (lower(hex(randomblob(16)))) NOT NULL",
                    )
                )
