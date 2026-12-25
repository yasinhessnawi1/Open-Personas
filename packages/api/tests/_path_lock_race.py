"""The delete-against-a-producer interleaving of T10's race ruling, forced by hooks.

A file's bytes sit at a content-addressed path. Its delete has removed its rows and, under
the path's lock, found no file referencing the path. Right then, before the delete removes
the bytes, a producer registers the same bytes at the same path. The hooks force exactly
that order:

- the delete's byte removal is wrapped: the first call (after the check, before anything
  is removed) starts the producer and waits until the producer has either registered or
  been refused the path's lock;
- the producer's lock step is wrapped to say which: before taking the lock for real it
  tries it without waiting (``pg_try_advisory_xact_lock`` on Postgres, ``BEGIN IMMEDIATE``
  with ``busy_timeout`` 0 on SQLite). Refused means the delete holds it.

With the lock, the producer is refused, the delete removes the bytes and commits, then the
producer takes the lock, puts the bytes back and records its row: the bytes survive. Without
the lock (the mutations), the producer registers inside the delete's window and the delete
then removes bytes a live version names.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from persona_api.services import file_version_store
from persona_api.services.artifact_storage import artifact_key
from persona_api.services.file_lifecycle import delete_files
from persona_api.services.file_registry import FileRegistrar
from persona_api.storage import LocalFileStorage
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from sqlalchemy.engine import Connection, Engine

DATA = b"a,b\n1,2\n"
NAME = "brief.csv"
_SETTLE_LIMIT_S = 30.0  # only a guard against a hang; the order never depends on it


class _HookedStorage(LocalFileStorage):
    def __init__(self, root: Path, on_delete: Any) -> None:  # noqa: ANN401 - a hook
        super().__init__(root)
        self._on_delete = on_delete

    def delete(self, key: str) -> bool:
        self._on_delete()
        return super().delete(key)


def run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    engine: Engine,
    root: Path,
    owner: str,
    persona: str,
) -> dict[str, Any]:
    """Run the interleaving. Returns what happened: ``refused`` (the producer was refused
    the lock while the delete held it), ``registered_first`` (the producer registered
    inside the delete's window), ``bytes_survive``, the producer's ``path`` and ``error``."""
    seen: dict[str, Any] = {"refused": False, "registered_first": False, "error": None}
    settled = threading.Event()
    producer_thread: dict[str, threading.Thread] = {}
    real_lock = file_version_store.PostgresFileVersionStore._lock_paths  # noqa: SLF001

    def _lock(
        self: file_version_store.PostgresFileVersionStore,
        conn: Connection,
        persona_id: str,
        paths: list[str],
    ) -> None:
        if threading.current_thread() is producer_thread.get("t") and not _try_lock(
            conn, owner, persona_id, paths
        ):
            seen["refused"] = True
            settled.set()
        real_lock(self, conn, persona_id, paths)

    monkeypatch.setattr(file_version_store.PostgresFileVersionStore, "_lock_paths", _lock)

    plain = LocalFileStorage(root)
    registrar = FileRegistrar(
        rls_engine=engine, file_storage=plain, owner_id=owner, persona_id=persona
    )
    first = registrar.register_new(
        DATA, name=NAME, origin="produced", source="persona_self", actor=persona
    )
    path = first.version.workspace_path

    def _produce() -> None:
        try:
            result = registrar.register_new(
                DATA, name=NAME, origin="produced", source="persona_self", actor=persona
            )
            seen["path"] = result.version.workspace_path
            if not settled.is_set():
                seen["registered_first"] = True
        except Exception as exc:  # noqa: BLE001 - reported to the test
            seen["error"] = exc
        finally:
            settled.set()

    def _on_delete() -> None:
        if "t" in producer_thread:
            return
        producer_thread["t"] = threading.Thread(target=_produce)
        producer_thread["t"].start()
        settled.wait(_SETTLE_LIMIT_S)

    delete_files(
        rls_engine=engine,
        file_storage=_HookedStorage(root, _on_delete),
        owner_id=owner,
        persona_id=persona,
        file_ids=[first.file.file_id],
    )
    producer_thread["t"].join(_SETTLE_LIMIT_S)
    seen["bytes_survive"] = plain.exists(artifact_key(owner, persona, path))
    seen["deleted_path"] = path
    return seen


def _try_lock(conn: Connection, owner: str, persona_id: str, paths: list[str]) -> bool:
    """Whether the path's lock is free now, asked without waiting. On Postgres a free lock
    is then held (it stacks with the real one); on SQLite the probe is rolled back."""
    if conn.dialect.name == "sqlite":
        conn.exec_driver_sql("PRAGMA busy_timeout = 0")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError:
            return False
        else:
            conn.exec_driver_sql("ROLLBACK")
            return True
        finally:
            conn.exec_driver_sql("PRAGMA busy_timeout = 5000")
    key = file_version_store._path_key(owner, persona_id, paths[0])  # noqa: SLF001
    return bool(conn.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}).scalar())
