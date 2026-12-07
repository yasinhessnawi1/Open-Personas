"""A complete community import renames its sources even if Windows holds them a moment (R9-332).

The import closes the legacy SQLite engine and the Chroma backend, then renames both to
``*.migrated-<stamp>``. On Windows the closed files can stay held for a moment (SQLite, an
antivirus or indexing scan), and a refused rename there failed the boot of an import that
had already finished. The rename now goes through ``rename_when_released``.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona import released_rename
from persona_api.db.community_import import CommunityImporter

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine


def _importer(tmp_path: Path) -> CommunityImporter:
    sqlite_path = tmp_path / ".persona_community.db"
    sqlite_path.write_bytes(b"")
    chroma_path = tmp_path / ".persona_chroma"
    chroma_path.mkdir()
    # The rename touches only the two source paths, never the target or the embedder.
    engine: Engine = None  # type: ignore[assignment]
    return CommunityImporter(
        sqlite_path=sqlite_path,
        chroma_path=chroma_path,
        target_engine=engine,
        embedder=None,  # type: ignore[arg-type]
    )


def test_a_source_held_for_a_moment_is_still_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    importer = _importer(tmp_path)
    real = Path.rename
    refused: list[str] = []

    def _held_once(src: Path, dest: Path) -> Path:
        if src.name == ".persona_chroma" and not refused:
            refused.append(src.name)
            raise PermissionError(13, "Access is denied")
        return real(src, dest)

    monkeypatch.setattr(Path, "rename", _held_once)
    # Retry here on every platform, with no real wait, so the test runs the same anywhere.
    original = released_rename.rename_when_released

    def _fast(src: Path, dest: Path, **kwargs: Any) -> Path:  # noqa: ANN401
        return original(src, dest, attempts=3, sleep=lambda _s: None, **kwargs)

    monkeypatch.setattr("persona_api.db.community_import.rename_when_released", _fast)

    renamed = importer._rename_sources()  # noqa: SLF001

    assert refused == [".persona_chroma"]
    names = sorted(Path(p).name for p in renamed)
    assert names[0].startswith(".persona_chroma.migrated-")
    assert names[1].startswith(".persona_community.db.migrated-")
    assert not (tmp_path / ".persona_chroma").exists()
    assert not (tmp_path / ".persona_community.db").exists()
