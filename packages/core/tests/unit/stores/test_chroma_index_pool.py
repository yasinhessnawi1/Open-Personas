"""Every collection stays queryable when one process holds many of them (R9-345).

Chroma sizes its pool of loaded vector indexes from the process's file handle limit. On Windows
the default left room for one index per cache shard, so two collections on the same shard pushed
each other out, and the one pushed out failed its next query with "Nothing found on disk". The
community boot test hit this about once in 64 runs, because a new persona writes two
collections. Thirty collections on one backend collide almost every time with the old limit and
practically never with the raised one, so on Windows the first test below fails without the fix.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.schema.chunks import PersonaChunk
from persona.stores.chroma import ChromaBackend
from persona.stores.chroma_pool import WANTED_FILE_HANDLES, WINDOWS_MSVCRT_CEILING
from persona.stores.embedder import HashEmbedder

if TYPE_CHECKING:
    from pathlib import Path

_NOW = datetime(2026, 12, 10, tzinfo=UTC)
_PERSONAS = 30


def test_every_persona_finds_its_memory_after_many_are_written(tmp_path: Path) -> None:
    pytest.importorskip("chromadb")
    backend = ChromaBackend(persist_path=tmp_path / "chroma", embedder=HashEmbedder())
    personas = [f"persona_{i:02d}" for i in range(_PERSONAS)]
    for persona_id in personas:
        # A read first, as the stores do before they write. Chroma rebuilds a collection's
        # index from its log on the first read only, so an index pushed out after that read
        # stays lost to queries; with no read first, the first query would rebuild it.
        assert backend.get_all(persona_id=persona_id, store_kind="identity") == []
        chunk = PersonaChunk(id=f"{persona_id}-name", text=f"I am {persona_id}", created_at=_NOW)
        backend.upsert(persona_id=persona_id, store_kind="identity", chunks=[chunk])

    unreadable = []
    for persona_id in personas:
        hits = backend.query(persona_id=persona_id, store_kind="identity", text="I am", top_k=1)
        if [hit.id for hit in hits] != [f"{persona_id}-name"]:
            unreadable.append(persona_id)
    backend.close()

    assert unreadable == []


def test_the_backend_raises_the_file_limits_chroma_sizes_its_pool_from(tmp_path: Path) -> None:
    pytest.importorskip("chromadb")
    ChromaBackend(persist_path=tmp_path / "chroma", embedder=HashEmbedder()).close()

    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415 - Windows only

        assert ctypes.windll.msvcrt._getmaxstdio() >= WINDOWS_MSVCRT_CEILING
        assert ctypes.cdll.ucrtbase._getmaxstdio() >= WANTED_FILE_HANDLES
    else:
        import resource  # noqa: PLC0415 - not on Windows

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft != resource.RLIM_INFINITY:
            wanted = WANTED_FILE_HANDLES
            if hard != resource.RLIM_INFINITY:
                wanted = min(wanted, hard)
            assert soft >= wanted
